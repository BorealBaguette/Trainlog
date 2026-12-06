-- The family a type belongs to ('Boeing 737 NG'), from base_data/airliners.csv.
-- NULL: the type is a family of its own. A type named like its family ('Boeing 777') is
-- the code for any of it: no model, but flying it counts for the family.
ALTER TABLE airliners ADD COLUMN IF NOT EXISTS family TEXT;
