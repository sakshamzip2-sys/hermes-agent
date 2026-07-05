# Credentials — __SLUG__

Env-var NAMES this agent needs at runtime. NAMES ONLY — never a value. Ops injects the
value at install from engineering-ops/.env, filtered through factory-keys.yaml for this
agent's risk class (`__RISK_CLASS__`). A name not in the class allow-set is DENIED at
install, not silently granted. If this agent needs no credentials beyond the shared model
key, leave the table empty.

| Env var | Why this agent needs it | Risk class allowed |
|---------|-------------------------|--------------------|
| `${OC_ROUTER_API_KEY}` | Model access via OC-router | all |
