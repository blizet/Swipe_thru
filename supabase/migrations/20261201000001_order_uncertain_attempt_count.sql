-- Apply before rolling out the bounded uncertain-order retry handling.
ALTER TABLE public.order_commit_outbox
    ADD COLUMN uncertain_attempt_count integer NOT NULL DEFAULT 0
    CHECK (uncertain_attempt_count >= 0);
