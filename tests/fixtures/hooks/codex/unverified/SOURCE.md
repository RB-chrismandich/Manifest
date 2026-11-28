# Codex shared-check hook fixture — source: unverified

The shared-check adapter maps no Codex events to checks; it is separate from
native plugin hooks. The generic payload exercises the adapter's bounded
stdin handling. It does not claim to match any native Codex event.

Every well-formed event this adapter receives reports `{"coverage": "unsupported"}`.
