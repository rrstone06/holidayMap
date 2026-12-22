-- Launch regions (NC county FIPS). Run after db/schema.sql.
INSERT INTO regions (name, state, county_fips, is_active, min_pins) VALUES
  ('Triangle',  'NC', '{37183,37063,37135,37037,37101}', TRUE, 25),  -- Wake, Durham, Orange, Chatham, Johnston
  ('Triad',     'NC', '{37081,37067,37057,37151,37001}', TRUE, 25),  -- Guilford, Forsyth, Davidson, Randolph, Alamance
  ('Charlotte', 'NC', '{37119,37025,37071,37179,37097}', TRUE, 25)   -- Mecklenburg, Cabarrus, Gaston, Union, Iredell
ON CONFLICT (name, state) DO NOTHING;

SELECT ensure_events(EXTRACT(YEAR FROM current_date)::smallint);
SELECT ensure_events((EXTRACT(YEAR FROM current_date) + 1)::smallint);
