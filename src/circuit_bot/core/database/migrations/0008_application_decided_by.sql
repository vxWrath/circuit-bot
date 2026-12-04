-- One decider column for both outcomes, so a stale card press can name the
-- decider for either.  Approved rows keep theirs through the rename.
ALTER TABLE team_applications RENAME COLUMN approved_by TO decided_by;
