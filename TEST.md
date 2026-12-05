# Factory test recipe

Use the development environment and pinned Omnigent checkout from the [setup guide](README.md#checks). Run the checks for the areas the candidate changes. Record the exact commit, the commands you ran, and their results. State any check you could not run and why.

## Controller and native integration

```sh
python -m unittest discover -s tests -v
PYTHONPATH=integrations/omnigent/native/src \
  python -m unittest discover -s integrations/omnigent/native/tests -p 'test_*.py' -v
```

For verification or PR changes, exercise the full candidate handoff in the controller tests. Confirm that a failed check stops publication, the reviewer receives the failing receipt, and the draft identifies the exact passing candidate after repair.

For controller scheduling or approval changes, use a disposable repository and start the workflow through its normal approval or intake entry point. Cover a rejected request and an accepted request. Inspect the queue, worker dispatch receipts, candidate commit, verifier result, and final draft state. For a retry or recovery change, interrupt at the relevant stage and restart the controller against the same ledger before checking the final result.

## Orbit and Factory Board

For changes to send-off navigation or review, run the compiled candidate against real local Factory and Omnigent services in Chromium. The fixture uses synthetic accounts, a disposable repository, and a local draft receipt. [Native browser setup](integrations/omnigent/native/README.md#verify-the-integration)

```sh
python integrations/omnigent/native/tests/smoke_chat_factory.py "$OMNI_CHECKOUT" \
  --orbit-only --output /tmp/factory-orbit-acceptance

python integrations/omnigent/native/tests/smoke_chat_board.py "$OMNI_CHECKOUT" \
  --board-layout-only --output /tmp/factory-board-acceptance

python integrations/omnigent/native/tests/smoke_chat_board.py "$OMNI_CHECKOUT" \
  --claims-only --output /tmp/factory-claims-acceptance
```

- Create and edit separate drafts in one Orbit chat. Approve the intended revision and follow its exact candidate through independent checks and review to the draft receipt and Factory Board.
- Check the handback while CI is pending, on the wrong head, on the verified head, and after its evidence becomes stale.
- At 320 px and 390 px, open the send-off panel with touch, enter a draft, and cancel deletion from the keyboard. Check that focus returns to the control and the draft can still be sent off.
- At 1540, 1100, 390, and 320 px, switch between Board views and check heading and navigation geometry, overflow, and the Claims link. Use the keyboard on desktop and touch on mobile. Check the round trip from the board to Recent sessions.
- Exercise overlapping edit scopes across projects, release the blocking claims through the Board and source chat, and follow the waiting run through verification to its draft receipt. Check that a stale collaboration fence cannot release a current claim.
- Inspect the screenshots for layout and readable controls. Retain the recorded pass lines for any required interaction.

Factory runs the approved browser checks from its separately maintained verifier configuration. For a new repo or profile, register the relevant fixture in the pinned verifier image and include the required outcomes in the approval. [Configure browser acceptance](docs/sendoff-evidence.md#browser-acceptance-for-rendered-changes)
