# Entry provenance

New order intents freeze an `entry_provenance_v1` record when created:

- code SHA (`INVESTOR_CODE_SHA`, otherwise repository HEAD, otherwise unknown);
- SHA256 and field names of an explicit nonsecret settings allowlist, including
  universe candidate-add policy and upstream screener thresholds/source controls;
- assigned horizon, timing/source/trend attribution and the actual CIO entry plan;
- available decision/model/prompt hash/version and decision timestamp.

The same record is copied to the submitted/recovered order and to a lifecycle
only through a decision link and matching symbol/venue/time. Existing frozen
records are never replaced. Symbol-plus-time inference may still supply legacy
attribution tags, but is marked as inferred and cannot establish provenance,
even on a subsequent pass. Historical rows do not receive current code/config.

Performance FIFO and decision classification do not consult today's watchlist.
They prefer frozen entry provenance, then an explicitly frozen stored trial,
then the recorded policy/plan. Unlabelled history stays unknown. A legacy trial
or policy is a stored fallback, not proof of entry-time capture; historical
coverage still needs to be measured separately. The method trial and the
mutable live exit policy are distinct; this change does not alter live exit
rules or thresholds.

The settings hash is not a full settings dump. Keys, tokens, DSNs and secret
types are excluded, including from hashing. Missing model/prompt metadata stays
missing. Deployment should supply `INVESTOR_CODE_SHA` from the built artifact;
a repository HEAD fallback alone does not establish process start time or a
clean deployed tree. Code/deployment correlation is tracked under backlog 13.
