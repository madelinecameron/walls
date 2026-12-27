ALTER TABLE walls
    ADD COLUMN progress text CHECK (progress IN ('fix-in-progress')),
    ADD COLUMN work_ref text;
