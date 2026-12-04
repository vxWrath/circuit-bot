-- Logos live with their rows as bytes, not as signed CDN urls on a queue
-- message.  A url expires and dies with the message; bytes survive both.
ALTER TABLE team_applications DROP COLUMN logo_url;
ALTER TABLE team_applications ADD COLUMN logo bytea;
ALTER TABLE team_applications ADD COLUMN logo_filename text;

ALTER TABLE teams DROP COLUMN logo_url;
ALTER TABLE teams ADD COLUMN logo bytea;
ALTER TABLE teams ADD COLUMN logo_filename text;
