# Security master and coverage

An **issuer** is a registrant identified by its SEC CIK. Trusty uses
`CIK` followed by ten digits. A **security** is an unclassified lineage
observed in the directory. A **listing interval** records a normalized ticker
and exchange from the first through the last snapshot that carried that key.
The first subsequent snapshot without it closes the interval. Read an ended
interval as **absent from SEC listings since** that observation date. The
directory alone supplies no legal delisting evidence.

A transition with exactly one ended and one new listing for the same CIK
may continue the lineage. It is labelled `exchange_change` for the same
normalized ticker, or `inferred_ticker_change` for a different ticker.
Simultaneous changes with multiple possible links remain separate. A ticker
can belong to different CIKs across or within snapshots. When spellings
normalize to the same key in a snapshot, the first stored row represents the
key and all original rows remain in the source table. Conflicting observed
names are retained as separate name intervals. The display name is the
lexically first observed name in the latest snapshot that includes the CIK.
First-snapshot intervals have truncated history.

## Research tiers

| Tier | Assignment |
| --- | --- |
| T0 | Implicit for any directory issuer without an open assignment. |
| T1 | Manually assigned base tier. |
| T2 | Manually assigned base tier, up to 500 open assignments. |
| T3 | Exactly the active tracked universe, capped at 50 as before. |

T3 takes precedence while the tracked company is active. A base assignment
continues independently. Add or remove T3 with `python -m ibi.universe`.
The tracked row and T3 interval are changed under the same lock and
transaction. An inactive issuer can be added again to open a new interval.

```sh
python -m ibi.securities tier set CIK0000320193 T2 --reason "Research queue"
python -m ibi.securities tier clear CIK0000320193 --reason "Completed review"
python -m ibi.securities tier list --tier T2
```

Tier edits accept an exact CIK or a unique current listing ticker. Use the
CIK for ambiguous or absent tickers. A set stores the trimmed reason on the
new assignment. Clear requires a reason and closes the interval without
overwriting its original assignment reason. Setting the same tier or clearing
an already empty base assignment reports that no change was needed.

## Manual sync and coverage

```sh
python -m ibi.securities sync
python -m ibi.securities sync --rebuild
python -m ibi.securities sync --check
```

Sync uses committed `source_documents` and `security_listings` rows, ordered
by UTC retrieval time and source-document ID. A newly discovered earlier
snapshot triggers a transactional rebuild. It retains all issuers, tiers and
coverage history and replays the derived names and listings. Security IDs
and listing-interval primary keys are rebuild-scoped projection identifiers.
Keep them out of URLs and persisted external references. Use the issuer CIK
for stable identity. Sync prints aggregate counts, including
`t3_reconciled`, and performs no network requests or raw-archive file reads.

The four configured datasets are SEC listings, submissions, companyfacts,
and calculated metrics. Coverage records distinguish available, missing,
error, not attempted, and not applicable. A hashed committed archive retains
available status after a failed fetch, with the failed attempt referenced.
Calculated coverage checks stored results for the latest generation of the
active version pair (the current research default pair where no activation
exists). Availability indicates stored evidence, including results carrying
uncertainty. It does not recalculate metrics or certify that each period has
a numeric result. Market prices, news, analyst estimates, ETF holdings, and
private funding have registry entries only and should display
“Not available — no source configured”.

Coverage changes close the old record and append a new one. Repeating a sync
with unchanged evidence writes nothing. SEC listing coverage points to the
snapshot where the current status began. Ticker or share-class changes within
continuous presence keep the existing coverage origin. For an absent issuer,
the origin is the snapshot that closed the last listing interval. Issuers
that have never appeared have no listing evidence timestamp or source ID.

`listings_known_at` queries SEC snapshot retrieval and observation timestamps.
A late-imported snapshot can therefore change a historical
observation-time result after replay. `coverage_known_at` queries Trusty's
recorded knowledge using `recorded_at` and `superseded_at`. A later recording
does not change what the coverage query returns for an earlier knowledge time.
The timestamps do not establish dates of legal listing changes.

Write commands take the shared maintenance lock immediately. Exit codes are
0 for success, 1 for a lock-access, database, or sync evidence error, 2 for
invalid command input, and 75 for a busy lock. The read-only `sync --check`
also returns 3 for a stale watermark or 4 for inconsistent state. Its output
names only the failed check or reports aggregate snapshot status. Use the same
maintenance-lock path as the other Trusty tools.

## Migration and rollback

Revision `d91e45ac20b7` adds eight tables. Its backfill creates issuer
identities and historical T3 membership only for existing tracked records.
The backfill records no earlier membership history. Apply stored listing
snapshot history through manual sync.

For rollback, revert the code before downgrading the schema. The downgrade
removes only PR-4a tables. Legacy code can operate temporarily against the
upgraded schema. Its universe edits leave T3 history incomplete. After
redeploying the new code, run ordinary manual `python -m ibi.securities sync`
to reconcile T3 membership, then run `python -m ibi.securities sync --check`.
Monitor assignments created by reconciliation carry the provenance reason
“Reconciled from tracked_companies; membership change made without tier history”.
If a legacy deactivation left a monitor interval open, re-adding the company
closes that interval at the recorded deactivation and opens a new one with the
reason “Reopened after membership change made without tier history”. Both
re-add and sync clamp a recorded deactivation to the assignment start if
it predates that start. Unrecoverable membership history remains incomplete.
New universe commands require the upgraded schema.

A future production change requires separate owner authorization in this
order: verified backup → migrate → deploy → manual sync. PR-4a enables no
timer and performs no production operation.
