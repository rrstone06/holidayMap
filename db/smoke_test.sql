-- Smoke test: run against a fresh database after db/schema.sql
\set ON_ERROR_STOP 1
SELECT ensure_events(2026::smallint); SELECT ensure_events(2026::smallint);
SELECT season, starts_on, ends_on FROM events ORDER BY starts_on;
INSERT INTO regions(name,state,county_fips,is_active,min_pins) VALUES ('Raleigh-Durham','NC','{37183}',true,2);
INSERT INTO street_blocks(tlid,county_fips,name_norm,display_name,city,addr_from,addr_to,geom_line)
 VALUES (1,'37183','GLENWOOD AVE','Glenwood Ave','Raleigh',1400,1498,'LINESTRING(-78.65 35.80,-78.651 35.802)');
INSERT INTO places(region_id,kind,address_raw,address_norm,block_id,city,geom_exact) VALUES
 (1,'house','1412 Glenwood Ave','1412 GLENWOOD AVE RALEIGH NC',1,'Raleigh','POINT(-78.6503 35.8006)'),
 (1,'house','1420 Glenwood Ave','1420 GLENWOOD AVE RALEIGH NC',1,'Raleigh','POINT(-78.6506 35.8011)'),
 (1,'house','1430 Glenwood Ave','1430 GLENWOOD AVE RALEIGH NC',1,'Raleigh','POINT(-78.6508 35.8015)');
INSERT INTO listings(place_id,event_id,kind,confidence) SELECT 1,id,'house_display',0.9 FROM events WHERE season='christmas';
INSERT INTO listings(place_id,event_id,kind,confidence) SELECT 2,id,'house_display',0.85 FROM events WHERE season='christmas';
INSERT INTO listings(place_id,event_id,kind,confidence) SELECT 3,id,'house_display',0.5 FROM events WHERE season='christmas';
SELECT place_id,status FROM listings ORDER BY 1;
SELECT street,display_count,round(lat::numeric,5) lat,round(lng::numeric,5) lng FROM public_block_pins;
INSERT INTO opt_outs(address_norm,email,google_sub,confirmed_at) VALUES ('1430 GLENWOOD AVE RALEIGH NC','x@y.com','g1',now());
DO $$ BEGIN
  BEGIN INSERT INTO listings(place_id,event_id,kind) SELECT 3,id,'house_display' FROM events WHERE season='halloween';
        RAISE NOTICE 'FAIL: opt-out not enforced';
  EXCEPTION WHEN raise_exception THEN RAISE NOTICE 'OK: opt-out blocked'; END; END $$;
INSERT INTO reports(listing_id,reason,reporter_hash) VALUES (1,'privacy','h1');
SELECT place_id,status FROM listings ORDER BY 1;
SELECT count(*) AS pins_after_hide FROM public_block_pins;
