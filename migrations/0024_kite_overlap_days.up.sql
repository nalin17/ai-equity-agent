-- Stage 6a-2 (ADR-014, amendment of 22-Nov-2026): a daily Kite fetch asks again for the last 10 days already stored,
-- to see whether Zerodha re-adjusted the history. Those days are now stored again only when they are new; when an
-- overlapping day differs, the whole history is fetched again as before. The check itself is kept here: how many
-- overlapping days of the answer were found equal to the newest stored whole history (0 for every other fetch).
-- Removed with every other Kite table by purge-kite.
ALTER TABLE kt_fetches ADD COLUMN overlap_days INTEGER NOT NULL DEFAULT 0 CHECK (overlap_days >= 0);
