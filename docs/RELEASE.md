# Release and submission checklist

Use a clean local clone of the selected candidate. Run the judge quickstart,
then run `make lint`, `make test`, `make scan`, and
`.venv/bin/python -m scripts.check_release`. Record the candidate SHA, machine,
wall time, and outcomes. The history check searches known environment values
and common credential patterns. Review any flagged or skipped history and
verify code provenance against the [official brief](https://agentwarehack.com/brief/).

Before sharing the candidate:

- Confirm the open source license, Research & Study metadata, the named model
  and tier, the redacted trace, and the limitations in the Trap Pack report.
- Review the full data inventory, including binary artifacts and copied traces.
  Open the demo video and check its duration and that the visible trace and
  files come from the same real run. The default demo uses owned sandbox data.
- Get the owner's explicit approval for the chosen publication destination.
  Publish the checked release to that destination and verify the repository
  and demo link work without a login.
- Confirm each teammate registered individually. One person submits the
  public repository URL, demo link, team and track by November 30 at 18:00 UTC.
  Partner challenges are optional.
