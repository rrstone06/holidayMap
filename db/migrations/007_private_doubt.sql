-- A source called this public show a home. It stays off the map until an admin decides.
ALTER TABLE listings ADD COLUMN private_doubt BOOLEAN NOT NULL DEFAULT FALSE;
