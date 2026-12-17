insert into agency (name, county_code) values ('桃園市政府地政局', 'H') on conflict do nothing;
insert into project (name, county_code, agency_id, status, current_stage_id, summary, needs_review)
select '機場捷運A20站地區區段徵收', 'H', a.id, 'ongoing', null, '範例資料,請以官方公告更正。', true
from agency a where a.name = '桃園市政府地政局' and a.county_code = 'H';
