-- Active Advertisers search mode: which search produced a job, and the link
-- to a currently active ad for each of its leads.
ALTER TABLE jobs ADD COLUMN source VARCHAR(20) NOT NULL DEFAULT 'maps';
ALTER TABLE results ADD COLUMN ad_url VARCHAR(500) NULL;
