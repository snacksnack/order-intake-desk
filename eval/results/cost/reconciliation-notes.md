**Gaps, categorized (2026-12-12 UTC).** The replay agrees exactly: tokens equal and cost within $0.000001 for both
models. P1 shows Datadog $0.001189 (5.11%) and 5,543 tokens above the results file. Span search names one case
outside the file, `28fbe2e5-…`: DG-02's first extraction in the warm segment. It was billed and its emission was
sent, and then the P1 harness crashed before recording the case (the ERP stand-in assumed a resolved customer;
fixed, and the case was rerun). That span has exactly 5,543 tokens, and Datadog's estimate for it is $0.0011894.
Without it, Datadog's P1 estimate is $0.0232953 against the app's $0.023295. **Category: a harness recording gap
(the sender worked). Neither side has a pricing gap.** The point counts differ in the same way: 157 counted against
156 in the files. The per-model point sums match the spans: Sonnet exact, Haiku +$0.001189.

Not reconciled, by design: replay `…T011511` (sent its spans, then its points under the refused `harbor.*` name)
and P1 `…T011527` (stopped after 3 calls for the rename; points under `harbor.*`). Their spans are in Datadog
under their own version labels. The ledger records their spend ($0.0064 for the stopped P1), and no file claims
them.
