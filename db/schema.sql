create extension if not exists postgis;
create extension if not exists pg_trgm;
create or replace function norm_name(t text) returns text
language sql immutable as $$
  select regexp_replace(
           regexp_replace(translate(coalesce(t,''), '臺', '台'),
             '(區段徵收|開發案|開發區|特定區|地區|附近|計畫|案)', '', 'g'),
           '\s|[()（）]', '', 'g')
$$;
create table county (code text primary key, name text not null unique);
insert into county (code, name) values
 ('A','臺北市'),('B','臺中市'),('C','基隆市'),('D','臺南市'),('E','高雄市'),('F','新北市'),
 ('G','宜蘭縣'),('H','桃園市'),('I','嘉義市'),('J','新竹縣'),('K','苗栗縣'),('M','南投縣'),
 ('N','彰化縣'),('O','新竹市'),('P','雲林縣'),('Q','嘉義縣'),('T','屏東縣'),('U','花蓮縣'),
 ('V','臺東縣'),('W','金門縣'),('X','澎湖縣'),('Z','連江縣');
create table district (
  code text primary key,
  county_code text not null references county(code),
  name text not null,
  geom geometry(MultiPolygon, 4326)
);
create table agency (
  id serial primary key,
  name text not null,
  county_code text references county(code),
  website text,
  unique (name, county_code)
);
create table stage (
  id smallint primary key,
  seq smallint not null unique,
  name text not null,
  description text
);
insert into stage (id, seq, name) values
 (1,1,'都市計畫擬定或變更'),(2,2,'區段徵收可行性評估'),(3,3,'報請核定開發範圍'),
 (4,4,'公聽會、協議價購'),(5,5,'區段徵收計畫書報核/審議'),(6,6,'核定公告'),
 (7,7,'徵收補償(發放地價補償費)'),(8,8,'工程施工'),(9,9,'土地分配(抵價地)'),(10,10,'完成並點交');
create type project_status as enum ('planned','ongoing','completed','cancelled');
create table project (
  id uuid primary key default gen_random_uuid(),
  name text not null,
  alt_names text[] not null default '{}',
  norm_name text generated always as (norm_name(name)) stored,
  county_code text not null references county(code),
  district_code text references district(code),
  agency_id int references agency(id),
  status project_status not null default 'planned',
  current_stage_id smallint references stage(id),
  area_hectare numeric(10,2),
  farmland_ratio numeric(5,2),
  boundary geometry(MultiPolygon, 4326),
  centroid geometry(Point, 4326),
  summary text,
  needs_review boolean not null default false,
  auto_created boolean not null default false,
  updated_at timestamptz not null default now(),
  created_at timestamptz not null default now()
);
create index project_boundary_gix on project using gist (boundary);
create index project_centroid_gix on project using gist (centroid);
create index project_name_trgm on project using gin (name gin_trgm_ops);
create index project_norm_trgm on project using gin (norm_name gin_trgm_ops);
create index project_county_idx on project (county_code, status);
create table project_stage_event (
  id bigserial primary key,
  project_id uuid not null references project(id) on delete cascade,
  stage_id smallint not null references stage(id),
  event_date date,
  is_expected boolean not null default false,
  note text,
  source_url text,
  created_at timestamptz not null default now(),
  unique (project_id, stage_id)
);
create table project_relation (
  project_id uuid references project(id) on delete cascade,
  related_project_id uuid references project(id) on delete cascade,
  relation_type text not null,
  primary key (project_id, related_project_id, relation_type),
  check (project_id <> related_project_id)
);
create type doc_type as enum
  ('main_plan','detailed_plan','announcement','public_hearing','approval','map','other');
create table project_document (
  id bigserial primary key,
  project_id uuid not null references project(id) on delete cascade,
  doc_type doc_type not null,
  title text not null,
  url text not null,
  published_on date,
  source_name text,
  created_at timestamptz not null default now(),
  unique (project_id, url)
);
create index project_doc_idx on project_document (project_id, doc_type);
create or replace function touch_project() returns trigger as $$
begin new.updated_at = now(); return new; end $$ language plpgsql;
create trigger trg_touch_project before update on project
for each row execute function touch_project();
create table land_transaction (
  id bigserial primary key,
  county_code text references county(code),
  district_code text references district(code),
  section_name text,
  land_no_masked text,
  land_use text,
  is_farmland boolean not null default false,
  trade_date date not null,
  area_sqm numeric(14,2),
  total_price numeric(16,0),
  unit_price_sqm numeric(12,2),
  note text,
  geom geometry(Point, 4326),
  source_file text,
  row_hash text not null unique,
  imported_at timestamptz not null default now()
);
create index lt_date_idx on land_transaction (trade_date);
create index lt_geom_gix on land_transaction using gist (geom);
create index lt_farm_idx on land_transaction (is_farmland, trade_date);
create index lt_section_idx on land_transaction (county_code, section_name);
create table project_section (
  project_id uuid references project(id) on delete cascade,
  county_code text references county(code),
  section_name text,
  primary key (project_id, county_code, section_name)
);
create table project_transaction (
  project_id uuid references project(id) on delete cascade,
  transaction_id bigint references land_transaction(id) on delete cascade,
  match_method text not null,
  primary key (project_id, transaction_id)
);
create index pt_tx_idx on project_transaction (transaction_id);
create or replace function project_price_stats(
  p_project uuid, p_from date, p_to date, p_bucket int default 1000
) returns table (
  month date, tx_count bigint, median_price numeric, mean_price numeric,
  mode_bucket numeric, low_sample boolean
) language sql stable security definer set search_path = public as $$
  with tx as (
    select date_trunc('month', t.trade_date)::date as m,
           t.unit_price_sqm as price,
           floor(t.unit_price_sqm / p_bucket) * p_bucket as bkt
    from project_transaction pt
    join land_transaction t on t.id = pt.transaction_id
    where pt.project_id = p_project and t.is_farmland and t.unit_price_sqm > 0
      and t.trade_date between p_from and p_to
  ),
  mode_calc as (
    select m, bkt, count(*) c,
           row_number() over (partition by m order by count(*) desc, bkt desc) rn
    from tx group by m, bkt
  )
  select s.m, s.n, s.med, s.avg, mc.bkt, s.n < 5
  from (select m, count(*) n,
               (percentile_cont(0.5) within group (order by price))::numeric med,
               round(avg(price), 2) avg
        from tx group by m) s
  left join mode_calc mc on mc.m = s.m and mc.rn = 1
  order by s.m;
$$;
create table subscription (
  user_id uuid references auth.users(id) on delete cascade,
  project_id uuid references project(id) on delete cascade,
  channels text[] not null default '{email}',
  created_at timestamptz not null default now(),
  primary key (user_id, project_id)
);
create table notification_channel (
  id bigserial primary key,
  user_id uuid not null references auth.users(id) on delete cascade,
  channel text not null,
  address text not null,
  extra jsonb,
  enabled boolean not null default true,
  unique (user_id, channel, address)
);
create table link_code (
  code text primary key,
  user_id uuid not null references auth.users(id) on delete cascade,
  channel text not null check (channel in ('line','telegram')),
  expires_at timestamptz not null default now() + interval '15 minutes'
);
create or replace function create_link_code(p_channel text) returns text
language plpgsql security definer set search_path = public as $$
declare c text;
begin
  if auth.uid() is null then raise exception '需要登入'; end if;
  c := upper(substr(md5(random()::text || clock_timestamp()::text), 1, 8));
  insert into link_code (code, user_id, channel) values (c, auth.uid(), p_channel);
  return c;
end $$;
create table source_watch (
  id serial primary key,
  name text not null,
  url text not null unique,
  project_id uuid references project(id),
  parser text,
  last_hash text,
  last_checked timestamptz,
  last_changed timestamptz
);
create type change_type as enum
  ('stage_change','new_document','new_transaction_batch','price_alert','other',
   'new_project','committee_notice','committee_result');
create table change_event (
  id bigserial primary key,
  project_id uuid references project(id) on delete cascade,
  type change_type not null,
  title text not null,
  detail jsonb,
  source_url text,
  created_at timestamptz not null default now()
);
create index ce_project_idx on change_event (project_id, created_at desc);
create table notification_queue (
  id bigserial primary key,
  user_id uuid not null references auth.users(id) on delete cascade,
  event_id bigint not null references change_event(id) on delete cascade,
  channel text not null,
  status text not null default 'pending',
  attempts smallint not null default 0,
  sent_at timestamptz,
  unique (user_id, event_id, channel)
);
create index nq_pending_idx on notification_queue (status) where status = 'pending';
create or replace function enqueue_notifications() returns trigger as $$
begin
  insert into notification_queue (user_id, event_id, channel)
  select s.user_id, new.id, unnest(s.channels)
  from subscription s where s.project_id = new.project_id
  on conflict do nothing;
  return new;
end $$ language plpgsql;
create trigger trg_enqueue after insert on change_event
for each row execute function enqueue_notifications();
create or replace function log_stage_change() returns trigger as $$
begin
  if new.current_stage_id is distinct from old.current_stage_id then
    insert into change_event (project_id, type, title, detail)
    values (new.id, 'stage_change', new.name || ' 進度更新',
            jsonb_build_object('from', old.current_stage_id, 'to', new.current_stage_id));
  end if;
  return new;
end $$ language plpgsql;
create trigger trg_stage_change after update on project
for each row execute function log_stage_change();
create or replace function log_new_document() returns trigger as $$
begin
  insert into change_event (project_id, type, title, source_url)
  values (new.project_id, 'new_document', '新增文件:' || new.title, new.url);
  return new;
end $$ language plpgsql;
create trigger trg_new_doc after insert on project_document
for each row execute function log_new_document();
create type candidate_state as enum ('pending','approved','rejected','merged');
create table project_candidate (
  id bigserial primary key,
  source text not null,
  external_key text not null,
  name text not null,
  norm_name text generated always as (norm_name(name)) stored,
  county_code text references county(code),
  agency_name text,
  area_hectare numeric(10,2),
  status_text text,
  source_url text,
  raw jsonb,
  suggested_project_id uuid references project(id),
  similarity real,
  state candidate_state not null default 'pending',
  first_seen timestamptz not null default now(),
  last_seen timestamptz not null default now(),
  unique (source, external_key)
);
create index pc_state_idx on project_candidate (state, first_seen desc);
create or replace function approve_candidate(p_id bigint, p_stage smallint default null)
returns uuid language plpgsql as $$
declare c project_candidate; new_id uuid; ag int;
begin
  select * into c from project_candidate where id = p_id and state = 'pending';
  if not found then raise exception 'candidate % 不存在或已處理', p_id; end if;
  if c.agency_name is not null then
    insert into agency (name, county_code) values (c.agency_name, c.county_code)
    on conflict (name, county_code) do update set name = excluded.name returning id into ag;
  end if;
  insert into project (name, county_code, agency_id, status, current_stage_id, area_hectare, summary)
  values (c.name, c.county_code, ag, 'planned', p_stage, c.area_hectare, c.status_text)
  returning id into new_id;
  update project_candidate set state = 'approved', suggested_project_id = new_id where id = p_id;
  return new_id;
end $$;
create or replace function merge_candidate(p_id bigint, p_project uuid)
returns void language plpgsql as $$
begin
  update project p set alt_names = array_append(p.alt_names, c.name)
  from project_candidate c
  where c.id = p_id and p.id = p_project and not (c.name = any(p.alt_names));
  update project_candidate set state = 'merged', suggested_project_id = p_project where id = p_id;
end $$;
create table committee_meeting (
  id bigserial primary key,
  committee text not null,
  kind text not null check (kind in ('notice','minutes')),
  meeting_date date,
  title text not null,
  url text,
  text_hash text,
  first_seen timestamptz not null default now(),
  unique (committee, kind, meeting_date, title)
);
create table committee_meeting_project (
  meeting_id bigint references committee_meeting(id) on delete cascade,
  project_id uuid references project(id) on delete cascade,
  outcome text,
  snippet text,
  primary key (meeting_id, project_id)
);
create table pipeline_run (
  id bigserial primary key,
  trigger text not null default 'schedule',
  status text not null default 'running',
  started_at timestamptz not null default now(),
  finished_at timestamptz
);
create table pipeline_step (
  id bigserial primary key,
  run_id bigint not null references pipeline_run(id) on delete cascade,
  name text not null,
  status text not null,
  duration_s numeric(8,1),
  output_tail text,
  created_at timestamptz not null default now()
);
create index pipeline_step_run_idx on pipeline_step (run_id);
create or replace view project_public as
select p.id, p.name, p.alt_names, p.county_code, c.name as county_name, a.name as agency_name,
       p.status, p.current_stage_id, p.area_hectare, p.summary, p.needs_review, p.updated_at,
       ST_Y(coalesce(p.centroid, ST_PointOnSurface(p.boundary))) as lat,
       ST_X(coalesce(p.centroid, ST_PointOnSurface(p.boundary))) as lng
from project p
join county c on c.code = p.county_code
left join agency a on a.id = p.agency_id;
alter table county enable row level security;
alter table district enable row level security;
alter table agency enable row level security;
alter table stage enable row level security;
alter table project enable row level security;
alter table project_stage_event enable row level security;
alter table project_relation enable row level security;
alter table project_document enable row level security;
create policy pub_county on county for select using (true);
create policy pub_district on district for select using (true);
create policy pub_agency on agency for select using (true);
create policy pub_stage on stage for select using (true);
create policy pub_project on project for select using (true);
create policy pub_event on project_stage_event for select using (true);
create policy pub_rel on project_relation for select using (true);
create policy pub_doc on project_document for select using (true);
alter table subscription enable row level security;
create policy own_subs on subscription using (user_id = auth.uid()) with check (user_id = auth.uid());
alter table notification_channel enable row level security;
create policy own_channels on notification_channel using (user_id = auth.uid()) with check (user_id = auth.uid());
alter table link_code enable row level security;
alter table land_transaction enable row level security;
alter table project_transaction enable row level security;
alter table project_section enable row level security;
alter table source_watch enable row level security;
alter table change_event enable row level security;
alter table notification_queue enable row level security;
alter table project_candidate enable row level security;
alter table committee_meeting enable row level security;
alter table committee_meeting_project enable row level security;
alter table pipeline_run enable row level security;
alter table pipeline_step enable row level security;
grant select on project_public to anon, authenticated;
grant execute on function project_price_stats(uuid, date, date, int) to anon, authenticated;
grant execute on function create_link_code(text) to authenticated;
revoke execute on function create_link_code(text) from anon;
create or replace function project_price_summary(
  p_project uuid, p_from date, p_to date, p_bucket int default 1000
) returns table (tx_count bigint, median_price numeric, mean_price numeric, mode_bucket numeric)
language sql stable security definer set search_path = public as $$
  with tx as (
    select t.unit_price_sqm price, floor(t.unit_price_sqm / p_bucket) * p_bucket bkt
    from project_transaction pt join land_transaction t on t.id = pt.transaction_id
    where pt.project_id = p_project and t.is_farmland and t.unit_price_sqm > 0
      and t.trade_date between p_from and p_to
  )
  select count(*), (percentile_cont(0.5) within group (order by price))::numeric,
         round(avg(price), 2),
         (select bkt from tx group by bkt order by count(*) desc, bkt desc limit 1)
  from tx;
$$;
grant execute on function project_price_summary(uuid, date, date, int) to anon, authenticated;
