# The third held-out trap pack

Eleven inputs written on 2026-12-15 for this repository, after the detector's changes in
#28 and before any change on the account of #27, and a twelfth, a control, added after
their first run and before any change to the detector, with instances of the families those
changes added, three shapes neither earlier pack used, a control for the false-positive
side of each rule, and reference codes (`SWHC-` followed by six characters) of their own.
They are this repository's own, under its licence.

The rule of a held-out set: the detector is not changed on account of anything in here.
`RESULTS.md` is what one run said, and `tests/test_trap_pack_heldout_c.py` reads each
input through the ingest pipeline in mock mode and checks that the page still says what a
run says. The kinds each input carries are restated in that test and nowhere the agent can
read.

When a finding here is fixed in the detector, this pack stops being held out for that
shape: the page is updated in the same change, and a pack written after it is needed
before the detector is called held out again.
