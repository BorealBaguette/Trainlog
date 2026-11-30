-- The aircraft list gets a primary key, so base_data/airliners.csv can be loaded as an
-- upsert (new codes reach an existing database; rows edited on /admin/airliners are
-- left alone) and the admin page can no longer create a second row for a code.
--
-- Blank codes match nothing (trips join on material_type = iata); duplicates keep one row.
DELETE FROM airliners WHERE iata IS NULL OR btrim(iata) = '';
DELETE FROM airliners a
USING airliners b
WHERE a.iata = b.iata AND a.ctid > b.ctid;

ALTER TABLE airliners ADD PRIMARY KEY (iata);
