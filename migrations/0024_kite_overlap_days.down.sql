-- Undo 0024_kite_overlap_days (also used by purge-kite, followed by the up scripts).
ALTER TABLE kt_fetches DROP COLUMN overlap_days;
