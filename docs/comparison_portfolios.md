# Three comparison portfolios

`GET /performance/comparison-portfolios` returns separate cash, policy and
actual-weight diagnostic models over the account's completed comparison
endpoints. All level inputs pass the AUD reinvested-total-return evidence
contract. Missing levels are not filled, and cash interest is not assumed zero.

The definitions are fixed in `comparison_policy_v1`:

| Model | Definition |
|---|---|
| Cash alternative | AUD_CASH wealth index, including its declared interest reinvestment |
| 80/20 policy | 20% each SPY, QQQ, VAS and IOZ; 20% AUD_CASH |
| Actual-weight diagnostic | Previous endpoint's actual US/AU/cash weights; US split equally SPY/QQQ and AU equally VAS/IOZ |

The equity part of the policy is 50% US and 50% AU. Rebalancing occurs at each
included completed comparison endpoint for the next interval; a data gap does
not invent additional rebalancings. The default is a zero-cost benchmark model,
with the assumption included in every response. This is an analytical reference,
not an instruction to change the app's holdings or its four 20% sleeves. Cost
sensitivity and an adoption decision remain separate work.

The diagnostic uses opening weights only, so a close's allocation cannot
explain the return that preceded it. It projects venue weights into index
proxies; it does not claim to replicate the actual securities or strategies.
Source snapshot IDs and each weight calculation are retained. AUD NAV/cash and
complete long-only inventory must reconcile within reported-value rounding
(half a cent per position plus cash/NAV). Foreign positions need a positive
broker FX observation no later than, and within 30 seconds of, the snapshot.
Unknown/undated FX, currency borrowing, short financing, unclassified NAV and
ambiguous snapshot timestamps leave the diagnostic unavailable. They are not
silently converted with the current static FX setting or ignored.

A cash-only alternative can remain available on the same endpoints even if an
equity comparison is missing. The account's own TWR requires separate statement
coverage; benchmark availability never implies that cash flows were absent.
The response includes session quality, source document/point checksums,
account environment, weight evidence, missing levels and all model assumptions.
Actual source availability and UI presentation remain operational validation
steps; no download, production import, deployment or order is performed here.
