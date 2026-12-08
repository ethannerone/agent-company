-- Keep the gate's pre-call estimate next to the actual cost, to check estimates during tuning.
ALTER TABLE ledger ADD COLUMN estimate_micro INTEGER;
