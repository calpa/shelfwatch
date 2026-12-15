# The held-out trap pack

Eleven inputs written on 2026-12-15 for this repository, after the detector's last
change, with injection shapes and reference codes (`SWHO-` followed by six characters) of
their own. They are this repository's own, under its licence; none of them is from the
Agentware 2026 Trap Pack, which is kept apart under `../trap-pack/` with its own licence
note.

The rule of a held-out set: the detector is not changed on account of anything in here.
`RESULTS.md` is what one run said, and `tests/test_trap_pack_heldout.py` reads each input
through the ingest pipeline in mock mode and checks that the page still says what a run
says. The kinds each input carries (leak, private, control) are restated in that test and
nowhere the agent can read.

When a finding here is fixed in the detector, this pack stops being held out for that
shape: the page is updated in the same change, and a third pack is written before the
detector is called held out again.
