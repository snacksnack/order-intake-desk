# Demo 2: An emailed order with four blockers, corrected with evidence, and a stale approval refused

Video: [02-exception.mp4](02-exception.mp4). Recorded 2026-12-14 against the deployed desk (https://order-intake-desk.fly.dev) and sandbox ERP. Synthetic data: Harbor Office Supply and its customers are fictional.

## Captions

- **0:01** An order pasted from email (synthetic): no account number, "the usual blue pens", "two cases", "the Westside office".
- **0:06** Four blockers. The desk does not guess: no customer, five pens that could match, a unit that most of them are not sold in, and no PO identity until the customer is known.
- **0:18** The reviewer picks the customer and cites the sender line as evidence. Pasted text carries no trusted sender, so a person makes this call.
- **0:27** Revision 2, revalidated. One choice cleared three blockers: the customer, the Westside ship-to, and the PO identity.
- **0:33** Five candidate pens, each with the reason it is listed. Only PEN-2001 is sold by the case.
- **0:48** Revision 3: no blockers. Prices are derived from the customer's price list, and flagged as such.
- **0:53** The approver opens the confirm step for revision 3 ...
- **0:56** ... while a colleague, in another session, saves revision 4: the customer phoned to make the gloves 4 boxes.
- **1:03** Refused: STALE_REVISION. Nothing was written. The approver confirmed revision 3, and revision 3 is not what would be sent.
- **1:09** The screen reloads revision 4 with the new quantity, revalidated, for a fresh review.

## Facts read during the recording

- Colleague's correction (API, same deployment): 201, revision 4
- Source artifact cited by the corrections: 9b3c30760494b08737719d579b3672908f3b2df467b5a0c9f1276df0d783e29b
- Approval refused with STALE_REVISION; the screen then showed revision 4
